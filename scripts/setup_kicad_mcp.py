#!/usr/bin/env python3
"""On-demand installer & checker for upstream KiCAD-MCP-Server (MIT, stdlib only)."""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if __package__ == "scripts":
    from ._kicad_env import find_kicad_cli
else:
    from _kicad_env import find_kicad_cli

DEFAULT_MCP_REPO = "https://github.com/mixelpixx/KiCAD-MCP-Server.git"
DEFAULT_MCP_REF = "v2.9.0"
DEFAULT_MCP_BRANCH = DEFAULT_MCP_REF
PINNED_REF_COMMITS: dict[str, str] = {
    "v2.9.0": "9dd467c2ba8df09a23490cc0b463f3942e908cae",
}
_SHA1_HEX_RE = re.compile(r"^[0-9a-f]{40}$")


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
        "/Applications/KiCad*/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3",
        "/opt/homebrew/bin/python3",
        "/usr/bin/python3",
    ]
    for pat in patterns:
        matches = sorted(glob.glob(pat), reverse=True)
        for cand in matches:
            if Path(cand).is_file():
                return cand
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
        "pinned_commit": PINNED_REF_COMMITS.get(DEFAULT_MCP_REF),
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
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"Repository URL contains whitespace or control characters: {repo!r}")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(
            f"Unsupported repository URL scheme: {repo!r}; only https:// URLs are permitted."
        )


def _normalize_expected_commit(
    repo: str,
    branch: str,
    expected_commit: str | None,
) -> str | None:
    if expected_commit is not None:
        cleaned = expected_commit.strip().lower()
        if not _SHA1_HEX_RE.match(cleaned):
            raise ValueError(
                f"Invalid --expected-commit {expected_commit!r}; expected 40-character hex SHA-1."
            )
        return cleaned
    if repo.strip() == DEFAULT_MCP_REPO and branch in PINNED_REF_COMMITS:
        return PINNED_REF_COMMITS[branch]
    return None


def _is_detached_head(target: Path) -> bool:
    """Return True if git repository at `target` is in detached HEAD state."""
    git_exe = shutil.which("git") or "git"
    try:
        proc = subprocess.run(  # nosec B603
            [git_exe, "symbolic-ref", "-q", "HEAD"],
            cwd=str(target),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return False
    return proc.returncode != 0


def _verify_pinned_commit(target: Path, expected_commit: str) -> tuple[bool, str]:
    """Verify `git rev-parse HEAD` matches `expected_commit` (40-char lowercase SHA-1)."""
    git_exe = shutil.which("git") or "git"
    try:
        proc = subprocess.run(  # nosec B603
            [git_exe, "rev-parse", "HEAD"],
            cwd=str(target),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return False, "Timed out verifying HEAD commit"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        return False, f"Failed to verify HEAD commit: {detail}"
    actual = proc.stdout.strip().lower()
    if actual != expected_commit.lower():
        return (
            False,
            f"Pinned commit mismatch: expected {expected_commit}, got {actual}",
        )
    return True, actual


def _rmtree_readonly(path: Path) -> None:
    """Recursively delete directory tree, clearing read-only attributes (e.g. Windows .git objects)."""
    def _handle_err(func: Any, p: str, _exc_info: Any) -> None:
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(
            path,
            onexc=lambda func, p, exc: _handle_err(func, p, exc),
        )
    else:
        shutil.rmtree(path, onerror=_handle_err)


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
        # Detached HEAD tag checkouts cannot use `git pull --ff-only`; fetch + checkout FETCH_HEAD works for tags & branches.
        steps.append((["git", "fetch", "--depth", "1", "origin", branch], target))
        steps.append((["git", "checkout", "FETCH_HEAD"], target))
    steps.append((["npm", "install"], target))
    req_file = target / "requirements.txt"
    if not skip_pip and (dry_run or mode == "install" or req_file.is_file()):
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
    try:
        proc = subprocess.run(  # nosec B603
            resolved_cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
    except subprocess.TimeoutExpired:
        record["returncode"] = 124
        record["stderr_tail"] = ["Command timed out after 300s"]
        executed.append(record)
        return 124
    record["returncode"] = proc.returncode
    if proc.stdout:
        record["stdout_tail"] = proc.stdout.strip().splitlines()[-5:]
    if proc.stderr:
        record["stderr_tail"] = proc.stderr.strip().splitlines()[-5:]
    executed.append(record)
    return proc.returncode


def write_mcp_config(
    config_path: Path,
    install_dir: Path,
    kicad_python: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Merge `mcpServers.kicad` into an MCP client JSON config while preserving existing entries."""
    resolved_cfg = config_path.resolve()
    new_entry = build_mcp_config(install_dir, kicad_python=kicad_python)["mcpServers"]["kicad"]
    backup_path: Path | None = None

    if resolved_cfg.exists():
        raw_text = resolved_cfg.read_text(encoding="utf-8-sig")
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            raise ValueError(f"MCP config root must be a JSON object: {resolved_cfg}")
    else:
        data = {}

    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    elif not isinstance(servers, dict):
        raise ValueError(f"'mcpServers' in {resolved_cfg} must be a JSON object")

    servers["kicad"] = new_entry

    if not dry_run:
        resolved_cfg.parent.mkdir(parents=True, exist_ok=True)
        if resolved_cfg.exists():
            backup_path = resolved_cfg.with_name(resolved_cfg.name + ".bak")
            shutil.copy2(resolved_cfg, backup_path)
        with resolved_cfg.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")

    return {
        "status": "dry_run" if dry_run else "ok",
        "action": "write_config",
        "config_path": str(resolved_cfg),
        "backup_path": str(backup_path) if backup_path else None,
        "mcp_config": {"mcpServers": {"kicad": new_entry}},
    }


def _remove_mcp_config_entry(config_path: Path, dry_run: bool = False) -> dict[str, Any]:
    """Remove `mcpServers.kicad` from `config_path` while preserving other servers."""
    resolved_cfg = config_path.resolve()
    if not resolved_cfg.exists():
        return {"config_path": str(resolved_cfg), "removed": False, "reason": "file_not_found"}

    data = json.loads(resolved_cfg.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"MCP config root must be a JSON object: {resolved_cfg}")
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or "kicad" not in servers:
        return {"config_path": str(resolved_cfg), "removed": False, "reason": "entry_not_present"}

    del servers["kicad"]
    backup_path: Path | None = None
    if not dry_run:
        backup_path = resolved_cfg.with_name(resolved_cfg.name + ".bak")
        shutil.copy2(resolved_cfg, backup_path)
        with resolved_cfg.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
    return {
        "config_path": str(resolved_cfg),
        "removed": True,
        "backup_path": str(backup_path) if backup_path else None,
    }


def _is_safe_uninstall_target(target: Path) -> tuple[bool, str]:
    """Guard against accidental deletion of root, home, or non-MCP directories."""
    resolved = target.resolve()
    if resolved == Path(resolved.anchor) or resolved == Path.home().resolve():
        return False, f"Refusing to delete protected system/home directory: {resolved}"
    if resolved.exists():
        markers = (
            (resolved / ".git").exists(),
            (resolved / "dist" / "index.js").is_file(),
            (resolved / "package.json").is_file(),
        )
        if not any(markers):
            return (
                False,
                f"Refusing to delete {resolved}: missing KiCAD-MCP-Server markers (.git, package.json, or dist/index.js).",
            )
    return True, ""


def uninstall_mcp(
    install_dir: Path,
    config_path: Path | None = None,
    yes: bool = False,
    dry_run: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Uninstall external KiCAD-MCP-Server and optionally remove its entry from an MCP config."""
    target = install_dir.resolve()
    safe, reason = _is_safe_uninstall_target(target)
    if not safe:
        return 1, {"status": "error", "reason": reason}

    if not dry_run and not target.exists():
        return 1, {"status": "error", "reason": f"Install directory does not exist: {target}"}

    planned: list[tuple[list[str], Path | None]] = [
        (["rm", "-rf", str(target)], None),
    ]
    if config_path is not None:
        planned.append((["update-config", "--remove", "mcpServers.kicad", str(config_path.resolve())], None))

    if not _confirm_or_abort("uninstall", planned, yes=yes, dry_run=dry_run):
        return 2, {
            "status": "aborted",
            "reason": "User consent required before uninstalling external MCP.",
            "planned_commands": [" ".join(cmd) for cmd, _ in planned],
        }

    if not dry_run and target.exists():
        _rmtree_readonly(target)

    cfg_result: dict[str, Any] | None = None
    if config_path is not None:
        cfg_result = _remove_mcp_config_entry(config_path, dry_run=dry_run)

    payload: dict[str, Any] = {
        "status": "dry_run" if dry_run else "ok",
        "mode": "uninstall",
        "install_dir": str(target),
        "removed": not dry_run,
    }
    if cfg_result is not None:
        payload["config_update"] = cfg_result
    return 0, payload


def install_or_update_mcp(
    mode: str,
    install_dir: Path,
    repo: str,
    branch: str,
    skip_pip: bool,
    yes: bool,
    dry_run: bool,
    expected_commit: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Clone/update and build external KiCAD-MCP-Server on user consent."""
    _validate_repo_url(repo)
    pinned_sha = _normalize_expected_commit(repo, branch, expected_commit)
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

    env = check_environment(install_dir)
    if not dry_run and env["missing_prerequisites"]:
        return 1, {
            "status": "error",
            "reason": f"Missing prerequisites: {', '.join(env['missing_prerequisites'])}",
            "environment": env,
        }

    executed: list[dict[str, Any]] = []
    if mode == "install" and not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)

    prev_head: str | None = None
    if mode == "update" and not dry_run and (target / ".git").is_dir():
        git_exe = shutil.which("git") or "git"
        prev_proc = subprocess.run(  # nosec B603
            [git_exe, "rev-parse", "HEAD"],
            cwd=str(target),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if prev_proc.returncode == 0 and prev_proc.stdout.strip():
            prev_head = prev_proc.stdout.strip()

    git_step_count = 1 if mode == "install" else 2
    verified_commit: str | None = None
    commit_verified = False

    for idx, (cmd, cwd) in enumerate(planned):
        if (
            not dry_run
            and len(cmd) >= 5
            and cmd[1:5] == ["-m", "pip", "install", "-r"]
            and not (target / "requirements.txt").is_file()
        ):
            executed.append(
                {
                    "cmd": cmd,
                    "cwd": str(cwd) if cwd else None,
                    "skipped": True,
                    "reason": "requirements.txt not found",
                }
            )
            continue
        rc = _run_step(cmd, cwd=cwd, dry_run=dry_run, executed=executed)
        if rc != 0:
            return rc, {"status": "error", "step": " ".join(cmd[:2]), "steps": executed}
        if idx + 1 == git_step_count and not dry_run and pinned_sha is not None:
            ok, detail = _verify_pinned_commit(target, pinned_sha)
            if not ok:
                err_payload: dict[str, Any] = {
                    "status": "error",
                    "reason": detail,
                    "expected_commit": pinned_sha,
                    "steps": executed,
                }
                if mode == "install" and target.exists():
                    _rmtree_readonly(target)
                elif mode == "update" and prev_head:
                    git_exe = shutil.which("git") or "git"
                    subprocess.run(  # nosec B603
                        [git_exe, "checkout", prev_head],
                        cwd=str(target),
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=30,
                    )
                    err_payload["rolled_back_to"] = prev_head
                return 1, err_payload
            verified_commit = detail
            commit_verified = True

    result: dict[str, Any] = {
        "status": "dry_run" if dry_run else "ok",
        "mode": mode,
        "ref": branch,
        "expected_commit": pinned_sha,
        "commit_verified": commit_verified,
        "verified_commit": verified_commit,
        "install_dir": str(target),
        "steps": executed,
        "mcp_config": build_mcp_config(target),
    }
    if pinned_sha is None:
        result["warning"] = f"Ref {branch!r} on {repo!r} has no pinned commit SHA; skipping commit verification."
    return 0, result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check, install, update, configure, or uninstall external KiCAD-MCP-Server (MIT)."
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="Check prerequisites and MCP installation status (default)")
    action.add_argument("--install", action="store_true", help="Clone and build KiCAD-MCP-Server from upstream")
    action.add_argument("--update", action="store_true", help="Update and rebuild an existing KiCAD-MCP-Server checkout")
    action.add_argument("--uninstall", action="store_true", help="Remove installed KiCAD-MCP-Server checkout")
    action.add_argument("--print-config", action="store_true", help="Print ready-to-paste mcpServers JSON snippet")

    parser.add_argument(
        "--install-dir",
        type=Path,
        default=default_install_dir(),
        help="Target directory for KiCAD-MCP-Server checkout",
    )
    parser.add_argument("--repo", default=DEFAULT_MCP_REPO, help="Upstream Git repository URL (https:// only)")
    parser.add_argument(
        "--ref",
        "--branch",
        dest="branch",
        default=DEFAULT_MCP_REF,
        help=f"Pinned Git tag/branch to clone (default {DEFAULT_MCP_REF})",
    )
    parser.add_argument(
        "--expected-commit",
        default=None,
        help="Optional 40-char SHA-1 commit hash to enforce after clone/fetch",
    )
    parser.add_argument(
        "--write-config",
        type=Path,
        default=None,
        help="Merge mcpServers.kicad into (or remove on --uninstall from) target MCP client JSON file",
    )
    parser.add_argument("--skip-pip", action="store_true", help="Skip pip install -r requirements.txt")
    parser.add_argument("--yes", action="store_true", help="Confirm downloading/building/uninstalling without prompt")
    parser.add_argument("--dry-run", action="store_true", help="Print commands without executing network/build actions")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    if args.print_config:
        cfg = build_mcp_config(args.install_dir)
        print(json.dumps(cfg, indent=2))
        return 0

    if args.uninstall:
        try:
            rc, payload = uninstall_mcp(
                install_dir=args.install_dir,
                config_path=args.write_config,
                yes=args.yes,
                dry_run=args.dry_run,
            )
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"[{payload.get('status', 'done').upper()}] uninstall -> {args.install_dir}")
            if "reason" in payload:
                print(f"  Reason: {payload['reason']}")
        return rc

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
                expected_commit=args.expected_commit,
            )
            if rc == 0 and args.write_config is not None:
                payload["config_write"] = write_mcp_config(
                    args.write_config,
                    args.install_dir,
                    dry_run=args.dry_run,
                )
        except (OSError, json.JSONDecodeError, ValueError) as exc:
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

    if args.write_config is not None and not args.check:
        try:
            cfg_res = write_mcp_config(args.write_config, args.install_dir, dry_run=args.dry_run)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(cfg_res, indent=2))
        else:
            print(f"[{cfg_res['status'].upper()}] Wrote MCP config -> {cfg_res['config_path']}")
        return 0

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
