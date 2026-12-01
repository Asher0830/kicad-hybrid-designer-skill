#!/usr/bin/env python3
"""On-demand installer & checker for upstream KiCAD-MCP-Server (MIT, stdlib only)."""

from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_MCP_REPO = "https://github.com/mixelpixx/KiCAD-MCP-Server.git"
DEFAULT_MCP_REF = "v2.9.0"
DEFAULT_MCP_BRANCH = DEFAULT_MCP_REF


def default_install_dir() -> Path:
    """Return platform-appropriate default directory for external KiCAD-MCP-Server."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "KiCAD-MCP-Server"
        return Path.home() / ".kicad-mcp-server"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data) / "KiCAD-MCP-Server"
    return Path.home() / ".local" / "share" / "KiCAD-MCP-Server"


def find_kicad_python() -> str | None:
    """Locate KiCad's bundled Python interpreter if installed."""
    env_py = os.environ.get("KICAD_PYTHON")
    if env_py and Path(env_py).is_file():
        return env_py

    patterns = [
        r"C:\Program Files\KiCad\*\bin\python.exe",
        r"C:\Users\*\AppData\Local\Programs\KiCad\*\bin\python.exe",
        "/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3",
        "/usr/bin/python3",
    ]
    for pat in patterns:
        matches = sorted(glob.glob(pat), reverse=True)
        if matches and Path(matches[0]).is_file():
            return matches[0]
    return None


def find_kicad_cli() -> str | None:
    """Locate kicad-cli on PATH or standard install locations."""
    found = shutil.which("kicad-cli")
    if found:
        return found
    patterns = [
        r"C:\Program Files\KiCad\*\bin\kicad-cli.exe",
        r"C:\Users\*\AppData\Local\Programs\KiCad\*\bin\kicad-cli.exe",
    ]
    for pat in patterns:
        matches = sorted(glob.glob(pat), reverse=True)
        if matches:
            return matches[0]
    return None


def check_environment(install_dir: Path) -> dict[str, Any]:
    """Inspect local toolchain prerequisites and KiCAD-MCP-Server installation status."""
    tools = {
        "git": shutil.which("git"),
        "node": shutil.which("node"),
        "npm": shutil.which("npm"),
        "python": sys.executable,
        "kicad_cli": find_kicad_cli(),
        "kicad_python": find_kicad_python(),
    }
    entry_js = install_dir / "dist" / "index.js"
    installed = entry_js.is_file()
    missing_for_install = [name for name in ("git", "node", "npm") if not tools[name]]

    return {
        "install_dir": str(install_dir),
        "entry_point": str(entry_js),
        "installed": installed,
        "ready_to_install": len(missing_for_install) == 0,
        "missing_prerequisites": missing_for_install,
        "tools": tools,
        "upstream_repo": DEFAULT_MCP_REPO,
        "upstream_ref": DEFAULT_MCP_REF,
        "upstream_branch": DEFAULT_MCP_REF,
        "upstream_license": "MIT",
    }


def build_mcp_config(install_dir: Path, kicad_python: str | None = None) -> dict[str, Any]:
    """Generate a standard mcpServers configuration block for KiCAD-MCP-Server."""
    entry_js = (install_dir / "dist" / "index.js").resolve()
    server_cfg: dict[str, Any] = {
        "command": "node",
        "args": [str(entry_js)],
    }
    py_path = kicad_python or find_kicad_python()
    if py_path:
        server_cfg["env"] = {"KICAD_PYTHON": py_path}
    return {"mcpServers": {"kicad": server_cfg}}


def _validate_repo_url(repo: str) -> None:
    cleaned = repo.strip()
    if not cleaned:
        raise ValueError("Repository URL must not be empty.")
    allowed_prefixes = ("https://", "http://", "ssh://", "git@")
    if not cleaned.startswith(allowed_prefixes):
        raise ValueError(f"Unsupported repository URL scheme: {repo!r}")


def _plan_steps(
    mode: str,
    target: Path,
    repo: str,
    branch: str,
    skip_pip: bool,
    dry_run: bool,
) -> list[tuple[list[str], Path | None]]:
    steps: list[tuple[list[str], Path | None]] = []
    if mode == "install":
        steps.append((["git", "clone", "--depth", "1", "--branch", branch, repo, str(target)], None))
    else:
        steps.append((["git", "pull", "--ff-only"], target))
    steps.append((["npm", "install"], target))
    req_file = target / "requirements.txt"
    if not skip_pip and (dry_run or req_file.is_file()):
        py_exe = find_kicad_python() or sys.executable
        steps.append(([py_exe, "-m", "pip", "install", "-r", "requirements.txt"], target))
    steps.append((["npm", "run", "build"], target))
    return steps


def _confirm_or_abort(
    action_label: str,
    planned_cmds: list[tuple[list[str], Path | None]],
    yes: bool,
    dry_run: bool,
) -> bool:
    if dry_run or yes:
        return True
    print(f"Planned commands to {action_label} external KiCAD-MCP-Server (MIT):", file=sys.stderr)
    for cmd, cwd in planned_cmds:
        cwd_note = f" (cwd: {cwd})" if cwd else ""
        print(f"  $ {' '.join(cmd)}{cwd_note}", file=sys.stderr)
    if not sys.stdin.isatty():
        print(
            f"[CONSENT_REQUIRED] Refusing to {action_label} external KiCAD-MCP-Server in non-interactive mode "
            "without --yes. Review the planned commands above with the user, or re-run with --yes.",
            file=sys.stderr,
        )
        return False
    reply = input(f"Proceed to {action_label} external KiCAD-MCP-Server (MIT)? [y/N]: ").strip().lower()
    return reply in ("y", "yes")


def _run_step(cmd: list[str], cwd: Path | None, dry_run: bool, executed: list[dict[str, Any]]) -> int:
    # On Windows, npm is often npm.cmd; shutil.which resolves the runnable executable path.
    exe = shutil.which(cmd[0]) or cmd[0]
    resolved_cmd = [exe, *cmd[1:]]
    record: dict[str, Any] = {"cmd": resolved_cmd, "cwd": str(cwd) if cwd else None}
    if dry_run:
        record["dry_run"] = True
        executed.append(record)
        return 0
    proc = subprocess.run(resolved_cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, check=False)
    record["returncode"] = proc.returncode
    if proc.stdout:
        record["stdout_tail"] = proc.stdout.strip().splitlines()[-5:]
    if proc.stderr:
        record["stderr_tail"] = proc.stderr.strip().splitlines()[-5:]
    executed.append(record)
    return proc.returncode


def install_or_update_mcp(
    mode: str,
    install_dir: Path,
    repo: str,
    branch: str,
    skip_pip: bool,
    yes: bool,
    dry_run: bool,
) -> tuple[int, dict[str, Any]]:
    """Clone/update and build external KiCAD-MCP-Server on user consent."""
    _validate_repo_url(repo)
    env = check_environment(install_dir)
    if not dry_run and env["missing_prerequisites"]:
        return 1, {
            "status": "error",
            "reason": f"Missing prerequisites: {', '.join(env['missing_prerequisites'])}",
            "environment": env,
        }

    target = install_dir.resolve()
    if mode == "install" and target.exists() and (target / ".git").exists():
        return 1, {
            "status": "error",
            "reason": f"Directory already contains a git checkout: {target}. Use --update instead.",
        }
    if mode == "update" and not dry_run and not (target / ".git").is_dir():
        return 1, {
            "status": "error",
            "reason": f"No existing git checkout at {target}. Use --install first.",
        }

    planned = _plan_steps(mode=mode, target=target, repo=repo, branch=branch, skip_pip=skip_pip, dry_run=dry_run)
    if not _confirm_or_abort(mode, planned, yes=yes, dry_run=dry_run):
        return 2, {
            "status": "aborted",
            "reason": "User consent required before downloading external MCP.",
            "planned_commands": [" ".join(cmd) for cmd, _ in planned],
        }

    executed: list[dict[str, Any]] = []
    if mode == "install" and not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)

    for cmd, cwd in planned:
        rc = _run_step(cmd, cwd=cwd, dry_run=dry_run, executed=executed)
        if rc != 0:
            return rc, {"status": "error", "step": " ".join(cmd[:2]), "steps": executed}

    return 0, {
        "status": "dry_run" if dry_run else "ok",
        "mode": mode,
        "ref": branch,
        "install_dir": str(target),
        "steps": executed,
        "mcp_config": build_mcp_config(target),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check, install, or update external KiCAD-MCP-Server (MIT) on demand."
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="Check prerequisites and MCP installation status (default)")
    action.add_argument("--install", action="store_true", help="Clone and build KiCAD-MCP-Server from upstream")
    action.add_argument("--update", action="store_true", help="Update and rebuild an existing KiCAD-MCP-Server checkout")
    action.add_argument("--print-config", action="store_true", help="Print ready-to-paste mcpServers JSON snippet")

    parser.add_argument(
        "--install-dir",
        type=Path,
        default=default_install_dir(),
        help="Target directory for KiCAD-MCP-Server checkout",
    )
    parser.add_argument("--repo", default=DEFAULT_MCP_REPO, help="Upstream Git repository URL")
    parser.add_argument(
        "--ref",
        "--branch",
        dest="branch",
        default=DEFAULT_MCP_REF,
        help=f"Pinned Git tag/branch to clone (default {DEFAULT_MCP_REF})",
    )
    parser.add_argument("--skip-pip", action="store_true", help="Skip pip install -r requirements.txt")
    parser.add_argument("--yes", action="store_true", help="Confirm downloading/building without interactive prompt")
    parser.add_argument("--dry-run", action="store_true", help="Print commands without executing network/build actions")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    if args.print_config:
        cfg = build_mcp_config(args.install_dir)
        print(json.dumps(cfg, indent=2))
        return 0

    if args.install or args.update:
        mode = "install" if args.install else "update"
        try:
            rc, payload = install_or_update_mcp(
                mode=mode,
                install_dir=args.install_dir,
                repo=args.repo,
                branch=args.branch,
                skip_pip=args.skip_pip,
                yes=args.yes,
                dry_run=args.dry_run,
            )
        except ValueError as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"[{payload.get('status', 'done').upper()}] {mode} -> {args.install_dir}")
            if "reason" in payload:
                print(f"  Reason: {payload['reason']}")
            for st in payload.get("steps", []):
                print(f"  $ {' '.join(st['cmd'])}")
            if "mcp_config" in payload:
                print("\nPaste into your MCP client config (.mcp.json / claude_desktop_config.json):")
                print(json.dumps(payload["mcp_config"], indent=2))
        return rc

    env = check_environment(args.install_dir)
    if args.json:
        print(json.dumps(env, indent=2))
    else:
        status = "INSTALLED" if env["installed"] else "NOT_INSTALLED"
        print(f"KiCAD-MCP-Server status : {status}")
        print(f"Install directory       : {env['install_dir']}")
        print(f"Upstream (MIT)          : {env['upstream_repo']} ({env['upstream_branch']})")
        print(f"Ready to install        : {env['ready_to_install']}")
        if env["missing_prerequisites"]:
            print(f"Missing prerequisites   : {', '.join(env['missing_prerequisites'])}")
        for k, v in env["tools"].items():
            print(f"  {k:<14}: {v or 'not found'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
